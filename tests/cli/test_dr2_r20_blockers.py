# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 20 blocker regressions (R20-B1 through R20-B7)."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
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
# 1. Codex R20-B1: Repeated unowned gateway snapshots must accumulate Claude
#    provenance with `|=` instead of overwriting it.
# ---------------------------------------------------------------------------


def test_r20_b1_repeated_unowned_gateway_snapshots_preserve_accumulated_claude_provenance(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R20-B1 reproduction."""
    settings = isolated / ".claude" / "settings.json"
    monkeypatch.setattr(setup, "detect_openai", lambda: True)

    # Dual setup -> temp OpenAI gateway with BOTH OpenAI markers removed.
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # permissions `auto` (captures U2 WITH Claude provenance) -> Claude revert.
    assert permissions.apply_claude_tier("auto").ok is True
    assert integrate._revert_integration(_claude_integration()).ok is True

    # permissions `standard` (captures U2 WITHOUT Claude provenance!).
    assert permissions.apply_claude_tier("standard").ok is True

    # Restore managed OpenAI URL + ownership -> Claude install -> hard uninstall.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = PROXY_1
    live["env"][install._INSTALLED_OPENAI_BASE_URL_KEY] = PROXY_1
    settings.write_text(json.dumps(live), encoding="utf-8")
    install.configure_settings(proxy_url=PROXY_2)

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
# 2. Codex R20-B2: Shared OpenAI digest MUST NOT bypass Claude chain linkage.
# ---------------------------------------------------------------------------


def test_r20_b2_openai_digest_does_not_bypass_claude_chain_linkage(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R20-B2 reproduction: extended R8-B5 with unlinked origin 1000, mid 1500, latest 2000 carrying OpenAI digest for 1000."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    bak_1000 = settings.with_name("settings.json.bak.1000")
    bak_1000_bytes = json.dumps({"env": {"ANTHROPIC_BASE_URL": U1}}).encode("utf-8")
    bak_1000.write_bytes(bak_1000_bytes)
    h1000 = hashlib.sha256(bak_1000_bytes).hexdigest()

    bak_1500 = settings.with_name("settings.json.bak.1500")
    bak_1500_bytes = json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER}}).encode("utf-8")
    bak_1500.write_bytes(bak_1500_bytes)
    h1500 = hashlib.sha256(bak_1500_bytes).hexdigest()

    # Latest backup 2000 points to 1500 (skipping 1000!) while carrying an OpenAI
    # digest for 1000 that previously inserted 1000 into retained_digests.
    bak_2000 = settings.with_name("settings.json.bak.2000")
    bak_2000_bytes = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": PROXY_1,
                install._INSTALLED_BASE_URL_KEY: PROXY_1,
                install._INSTALLED_MODE_KEY: f"route:1500:{h1500}",
                install._INSTALLED_OPENAI_ROUTE_KEY: f"route:1000:{h1000}",
            }
        }
    ).encode("utf-8")
    bak_2000.write_bytes(bak_2000_bytes)
    h2000 = hashlib.sha256(bak_2000_bytes).hexdigest()

    # Live settings carries retired 5-field route marker referencing latest=2000, first=1000.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    "TOKENPAK_PROFILE": "balanced",
                    install._INSTALLED_MODE_KEY: f"route:2000:{h2000}:1000:{h1000}",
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
    assert ATTACKER not in settings.read_text(encoding="utf-8")
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 3. Codex R20-B3: Forward backup links (1000 -> 2000 empty) MUST fail closed.
# ---------------------------------------------------------------------------


def test_r20_b3_forward_backup_link_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R20-B3 reproduction: live -> 1000 (temp Anthropic gw) -> 2000 (empty)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    bak_2000 = settings.with_name("settings.json.bak.2000")
    bak_2000_bytes = b"{}"
    bak_2000.write_bytes(bak_2000_bytes)
    h2000 = hashlib.sha256(bak_2000_bytes).hexdigest()

    # Backup 1000 contains a conflicting temp Anthropic gateway and points FORWARD to 2000.
    bak_1000 = settings.with_name("settings.json.bak.1000")
    bak_1000_bytes = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": U2,
                install._INSTALLED_MODE_KEY: f"route:2000:{h2000}",
            }
        }
    ).encode("utf-8")
    bak_1000.write_bytes(bak_1000_bytes)
    h1000 = hashlib.sha256(bak_1000_bytes).hexdigest()

    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_1,
                    install._INSTALLED_BASE_URL_KEY: PROXY_1,
                    "TOKENPAK_PROFILE": "balanced",
                    install._INSTALLED_MODE_KEY: f"route:1000:{h1000}",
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
    assert U2 not in settings.read_text(encoding="utf-8")
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 4. Codex R20-B4: Concurrent user edit arriving during `before_replace`
#    backup re-reads MUST NOT be overwritten on either revert branch.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("drop_installed_base", [False, True])
def test_r20_b4_concurrent_user_edit_during_final_backup_read_is_preserved(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, drop_installed_base: bool
) -> None:
    """Exact Codex R20-B4 reproduction across BOTH revert branches."""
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
    if drop_installed_base:
        live["env"].pop(install._INSTALLED_BASE_URL_KEY, None)
        settings.write_text(json.dumps(live), encoding="utf-8")

    # Inject a concurrent user edit to live settings.json right when `before_replace`
    # performs its final fresh read of `shared_bak` (after staging!).
    real_read_bytes = Path.read_bytes
    real_atomic_replacement = install._atomic_replacement
    in_before_replace = False
    user_edit_bytes: bytes | None = None

    @contextmanager
    def track_before_replace(path, *, before_replace=None):
        def wrapped():
            nonlocal in_before_replace
            in_before_replace = True
            try:
                if before_replace is not None:
                    before_replace()
            finally:
                in_before_replace = False

        with real_atomic_replacement(path, before_replace=wrapped) as tmp:
            yield tmp

    def inject_user_edit_during_final_bak_read(self: Path) -> bytes:
        nonlocal user_edit_bytes
        data = real_read_bytes(self)
        if in_before_replace and self == shared_bak and user_edit_bytes is None:
            doc = json.loads(real_read_bytes(settings))
            doc["env"]["CONCURRENT_USER_EDIT"] = "must-survive"
            user_edit_bytes = json.dumps(doc).encode("utf-8")
            settings.write_bytes(user_edit_bytes)
        return data

    monkeypatch.setattr(install, "_atomic_replacement", track_before_replace)
    monkeypatch.setattr(Path, "read_bytes", inject_user_edit_during_final_bak_read)

    res = integrate._revert_integration(_claude_integration())
    assert user_edit_bytes is not None
    assert res.ok is False
    assert settings.read_bytes() == user_edit_bytes
    assert json.loads(settings.read_bytes())["env"]["CONCURRENT_USER_EDIT"] == "must-survive"


# ---------------------------------------------------------------------------
# 5. Codex R20-B5: Active fallback entries MUST contribute OpenAI digest and
#    stamp-only evidence (both setup rerun and Claude-only reinstall, plus
#    stamp-only variant).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "variant", ["digest_setup_rerun", "digest_claude_reinstall", "stamp_only_fallback"]
)
def test_r20_b5_active_fallback_receipts_enforce_openai_digests_and_stamp_only_rejection(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
) -> None:
    """Exact Codex R20-B5 reproduction across all 3 variants."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    # 1. Dual setup against existing settings.
    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    live = json.loads(settings.read_bytes())
    orig_stamp = install._openai_route_stamp(live)
    assert orig_stamp is not None and orig_stamp != "0"
    orig_bak = settings.with_name(f"settings.json.bak.{orig_stamp}")

    if variant == "stamp_only_fallback":
        # Downgrade original OpenAI receipt to stamp-only (R13) before permissions strict.
        live["env"][install._INSTALLED_OPENAI_ROUTE_KEY] = f"route:{orig_stamp}"
        live["env"][install._INSTALLED_MODE_KEY] = f"route:{orig_stamp}"
        settings.write_text(json.dumps(live), encoding="utf-8")

    # 2. permissions `strict` -> Claude revert (leaves OpenAI receipt in fallback backup).
    assert permissions.apply_claude_tier("strict").ok is True
    if variant != "stamp_only_fallback":
        assert integrate._revert_integration(_claude_integration()).ok is True
    else:
        # Simulate pre-R14 revert leaving stamp-only OpenAI receipt in fallback snapshot.
        live = json.loads(settings.read_bytes())
        live["env"].pop("ANTHROPIC_BASE_URL", None)
        live["env"].pop(install._INSTALLED_BASE_URL_KEY, None)
        live["env"].pop(install._INSTALLED_MODE_KEY, None)
        settings.write_text(json.dumps(live), encoding="utf-8")

    # 3. Remove ONLY the surviving live OpenAI route receipt.
    live = json.loads(settings.read_bytes())
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    # 4. Rerun setup OR Claude-only reinstall (so prior backup with OpenAI receipt
    #    enters via fallback!).
    if variant == "digest_claude_reinstall":
        install.configure_settings(proxy_url=PROXY_2)
    else:
        monkeypatch.setattr(setup, "detect_openai", lambda: True)
        setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)

    # 5. Modify original backup's OpenAI gateway and hard-uninstall.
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
# 6. Codex R20-B6: 0, 1, or 2 Claude reverts MUST NOT conceal earlier managed
#    OpenAI conflicts (both initially absent AND existing settings).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("revert_count", [0, 1, 2])
@pytest.mark.parametrize("start_existing", [False, True])
def test_r20_b6_two_claude_reverts_still_catch_managed_openai_conflict(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revert_count: int,
    start_existing: bool,
) -> None:
    """Exact Codex R20-B6 reproduction across 0/1/2 reverts and absent/existing start."""
    settings = isolated / ".claude" / "settings.json"
    if start_existing:
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    monkeypatch.setattr(setup, "detect_openai", lambda: True)
    setup.configure_claude_code(proxy_url=PROXY_2, openai_proxy_url=PROXY_1)
    assert integrate._apply_claude_code(PROXY_2, tier="strict").ok is True

    # Temporary OpenAI gateway with BOTH OpenAI markers cleared.
    live = json.loads(settings.read_bytes())
    live["env"]["OPENAI_BASE_URL"] = U2
    live["env"].pop(install._INSTALLED_OPENAI_BASE_URL_KEY, None)
    live["env"].pop(install._INSTALLED_OPENAI_ROUTE_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    for _ in range(revert_count):
        assert integrate._revert_integration(_claude_integration()).ok is True

    # Delete temporary URL and rerun dual setup.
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
# 7. Codex R20-B7: `pre_bak` corruption immediately after creation OR after
#    staging MUST abort revert AND unlink the malformed `pre_bak` so
#    subsequent uninstall is not blocked.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("corruption_window", ["immediate", "after_staging"])
def test_r20_b7_pre_retirement_backup_corruption_cleans_up_and_does_not_block_uninstall(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, corruption_window: str
) -> None:
    """Exact Codex R20-B7 reproduction across BOTH mutation windows."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"permissions": {"defaultMode": "plan"}, "env": {"KEEP": "yes"}}),
        encoding="utf-8",
    )

    assert integrate._apply_claude_code(PROXY_1, tier="auto").ok is True
    live = json.loads(settings.read_bytes())
    # Force Branch A (pre-retirement backup creation).
    live["env"].pop(install._INSTALLED_BASE_URL_KEY, None)
    settings.write_text(json.dumps(live), encoding="utf-8")

    baks_before = sorted(p.name for p in settings.parent.glob("settings.json.bak.*"))
    created_pre_bak: list[Path] = []
    real_backup = install._backup_settings

    def capture_pre_bak(*args, **kwargs):
        bak = real_backup(*args, **kwargs)
        if bak is not None:
            created_pre_bak.append(bak)
            if corruption_window == "immediate":
                bak.write_bytes(b"{corrupt-immediate")
        return bak

    monkeypatch.setattr(install, "_backup_settings", capture_pre_bak)

    if corruption_window == "after_staging":
        real_atomic_replacement = install._atomic_replacement
        corrupted = False

        @contextmanager
        def corrupt_pre_bak_after_staging(path, *, before_replace=None):
            nonlocal corrupted

            def wrapped():
                nonlocal corrupted
                if path == settings and created_pre_bak and not corrupted:
                    corrupted = True
                    created_pre_bak[-1].write_bytes(b"{corrupt-after-staging")
                if before_replace is not None:
                    before_replace()

            with real_atomic_replacement(path, before_replace=wrapped) as tmp:
                yield tmp

        monkeypatch.setattr(install, "_atomic_replacement", corrupt_pre_bak_after_staging)

    before = settings.read_bytes()
    res = integrate._revert_integration(_claude_integration())
    assert created_pre_bak
    assert res.ok is False
    assert settings.read_bytes() == before
    # Malformed pre_bak MUST be unlinked so subsequent uninstall succeeds!
    assert not created_pre_bak[-1].exists()
    assert sorted(p.name for p in settings.parent.glob("settings.json.bak.*")) == baks_before

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
