# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 23 blocker regressions (R23-B1 through R23-B4)."""

from __future__ import annotations

import hashlib
import json
import time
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
# 1. Codex R23-B1: Authoritative `{}` boundary MUST agree across closure,
#    chronological validation, and restoration (both Repro A and mixed OpenAI).
# ---------------------------------------------------------------------------


def test_r23_b1_closure_empty_boundary_cannot_hide_conflict_consumed_by_restoration(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R23-B1 Repro A: 2000(temp gw+ownership+route:0), 3000({}), 4000(Claude->2000, OpenAI->3000), Live(Claude->2000)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    bak_2000 = settings.with_name("settings.json.bak.2000")
    bak_2000_bytes = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": U2,
                install._INSTALLED_BASE_URL_KEY: PROXY_1,
                install._INSTALLED_MODE_KEY: "route:0",
            }
        }
    ).encode("utf-8")
    bak_2000.write_bytes(bak_2000_bytes)
    h2000 = hashlib.sha256(bak_2000_bytes).hexdigest()

    bak_3000 = settings.with_name("settings.json.bak.3000")
    bak_3000_bytes = b"{}"
    bak_3000.write_bytes(bak_3000_bytes)
    h3000 = hashlib.sha256(bak_3000_bytes).hexdigest()

    settings.with_name("settings.json.bak.4000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_1,
                    install._INSTALLED_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_MODE_KEY: f"route:2000:{h2000}",
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:3000:{h3000}",
                }
            }
        ),
        encoding="utf-8",
    )

    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_1,
                    install._INSTALLED_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_MODE_KEY: f"route:2000:{h2000}",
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


@pytest.mark.parametrize(
    "pin_side", ["claude_pinned_openai_unpinned", "claude_unpinned_openai_pinned"]
)
def test_r23_b1_mixed_pinned_unpinned_openai_cannot_restore_gateway_before_empty_boundary(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_side: str
) -> None:
    """Codex R23-B1 Repro B: mixed pinned/unpinned history must not restore OpenAI gateway preceding `{}`."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    bak_1000 = settings.with_name("settings.json.bak.1000")
    bak_1000_bytes = json.dumps({"env": {"OPENAI_BASE_URL": U1}}).encode("utf-8")
    bak_1000.write_bytes(bak_1000_bytes)
    h1000 = hashlib.sha256(bak_1000_bytes).hexdigest()

    bak_2000 = settings.with_name("settings.json.bak.2000")
    bak_2000_bytes = b"{}"
    bak_2000.write_bytes(bak_2000_bytes)
    h2000 = hashlib.sha256(bak_2000_bytes).hexdigest()

    bak_3000 = settings.with_name("settings.json.bak.3000")
    bak_3000_bytes = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": PROXY_2,
                install._INSTALLED_BASE_URL_KEY: PROXY_2,
                install._INSTALLED_MODE_KEY: f"route:2000:{h2000}",
                "OPENAI_BASE_URL": PROXY_1,
                install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                install._INSTALLED_OPENAI_ROUTE_KEY: f"route:1000:{h1000}",
            }
        }
    ).encode("utf-8")
    bak_3000.write_bytes(bak_3000_bytes)
    h3000 = hashlib.sha256(bak_3000_bytes).hexdigest()

    if pin_side == "claude_pinned_openai_unpinned":
        live_env = {
            "ANTHROPIC_BASE_URL": PROXY_2,
            install._INSTALLED_BASE_URL_KEY: PROXY_2,
            install._INSTALLED_MODE_KEY: f"route:3000:{h3000}",
            "OPENAI_BASE_URL": PROXY_1,
            install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
        }
    else:
        live_env = {
            "ANTHROPIC_BASE_URL": PROXY_2,
            install._INSTALLED_BASE_URL_KEY: PROXY_2,
            "OPENAI_BASE_URL": PROXY_1,
            install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
            install._INSTALLED_OPENAI_ROUTE_KEY: f"route:3000:{h3000}",
        }
    settings.write_text(json.dumps({"env": live_env}), encoding="utf-8")

    codex_calls, stop_calls, check_calls, pkg_calls, cfg = _stub_all_destructive_callbacks(
        tmp_path, monkeypatch
    )
    before = settings.read_bytes()
    assert uninstall.run_uninstall(hard=True, yes=True, output_json=True) == 1
    assert settings.read_bytes() == before
    assert U1 not in settings.read_text(encoding="utf-8")
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


# ---------------------------------------------------------------------------
# 2. Codex R23-B2: Cross-channel closure MUST expand newly discovered active
#    intervals to a fixed point alongside receipt references.
# ---------------------------------------------------------------------------


def test_r23_b2_closure_expands_newly_discovered_intervals_and_catches_tampered_backup(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R23-B2 reproduction: 1000 -> 2000(tampered) <- 3000(retained digest) <- 4000 <- 5000."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    # 1000: base settings
    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    # 2000: earlier Claude reinstall backup (will be modified!)
    bak_2000 = settings.with_name("settings.json.bak.2000")
    b2000 = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": PROXY_1,
                install._INSTALLED_BASE_URL_KEY: PROXY_1,
                install._INSTALLED_MODE_KEY: f"route:1000:{h1000}",
                "KEEP": "yes",
            }
        }
    ).encode("utf-8")
    bak_2000.write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    # 3000: permissions capture retaining 2000's digest and sharing root stamp 1000
    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"bypassPermissions:1000:2000:{h1000}:{h2000}",
                    "KEEP": "yes",
                },
                "permissions": {"defaultMode": "bypassPermissions"},
            }
        ),
        encoding="utf-8",
    )

    # 4000: unpinned base/snapshot for OpenAI so Step 1 ONLY creates initial interval
    # (4000, None). The interval (1000, 5000) containing 2000 & 3000 is ONLY
    # discovered dynamically when closure expands 5000 -> 1000!
    bak_4000 = settings.with_name("settings.json.bak.4000")
    b4000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_4000.write_bytes(b4000)
    h4000 = hashlib.sha256(b4000).hexdigest()

    # 5000: sits inside (4000, None), links OpenAI->4000 (matched by Step 1)
    # AND Claude->1000 (dynamically discovering interval (1000, 5000)!).
    settings.with_name("settings.json.bak.5000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:1000:{h1000}",
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:4000:{h4000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # Live retains ONLY OpenAI routing pointing at 4000.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:4000:{h4000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # Tamper backup 2000 (whose digest is retained in 3000 inside newly discovered (1000, 4000)!).
    bak_2000.write_text(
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
# 3. Codex R23-B3: Exact backup filename preservation & numeric timestamp
#    collision rejection (`.bak.02000` + `.bak.2000` -> 1; `.bak.02000` alone -> 0).
# ---------------------------------------------------------------------------


def test_r23_b3_numeric_timestamp_collision_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R23-B3 collision repro: `.bak.02000` (bad OpenAI digest) + `.bak.2000` (clean)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()
    wrong_hash = "b" * 64

    # `.bak.02000` is syntactically valid internally (`route:1000` stamp-only Claude
    # + incorrect retained OpenAI digest `route:1000:<wrong_hash>`).
    settings.with_name("settings.json.bak.02000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: "route:1000",
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:1000:{wrong_hash}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )
    # `.bak.2000` is clean — must NOT mask `.bak.02000`!
    settings.with_name("settings.json.bak.2000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:1000:{h1000}",
                    "KEEP": "yes",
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
                    install._INSTALLED_MODE_KEY: f"route:1000:{h1000}",
                    "KEEP": "yes",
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


def test_r23_b3_single_valid_zero_padded_interval_backup_succeeds(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R23-B3 non-collision repro: single valid `.bak.02000` alone succeeds (exit 0)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    # Single valid zero-padded backup `.bak.02000` (NO `.bak.2000`).
    settings.with_name("settings.json.bak.02000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:1000:{h1000}",
                    "KEEP": "yes",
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
                    install._INSTALLED_MODE_KEY: f"route:1000:{h1000}",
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


# ---------------------------------------------------------------------------
# 4. Codex R23-B4: O(N) inverted index for closure (513 overlapping dual-channel
#    backups MUST stay < 10,000 provenance lookups and fast, NOT quadratic!).
# ---------------------------------------------------------------------------


def test_r23_b4_overlapping_dual_channel_closure_is_linear_not_quadratic(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact Codex R23-B4 performance test: 513 overlapping dual-channel backups."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    # Base backup 1000.
    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    # Build 513 backups (base 1000 + 256 low backups 1001..1256 + 256 high backups
    # 1257..1512) with overlapping dual-channel receipts:
    # high_1 (1512) links OpenAI->1000 and Claude->1001;
    # high_k (1513-k) links OpenAI->(1000+k-1) and Claude->(1000+k).
    # Without an inverted index, Phase B rescans all unmatched backups 256 times
    # (>250k provenance lookups); with an inverted index, each backup is indexed ONCE!
    low_hashes: dict[int, str] = {1000: h1000}
    for k in range(1, 257):
        low_ts = 1000 + k
        raw = json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    "KEEP": "yes",
                }
            }
        ).encode("utf-8")
        settings.with_name(f"settings.json.bak.{low_ts}").write_bytes(raw)
        low_hashes[low_ts] = hashlib.sha256(raw).hexdigest()

    for k in range(1, 257):
        high_ts = 1513 - k
        prev_low = 1000 + k - 1
        curr_low = 1000 + k
        raw = json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:{curr_low}:{low_hashes[curr_low]}",
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:{prev_low}:{low_hashes[prev_low]}",
                    "KEEP": "yes",
                }
            }
        ).encode("utf-8")
        settings.with_name(f"settings.json.bak.{high_ts}").write_bytes(raw)

    # Live has Claude pinned to 1000 (interval (1000, None) spans all 512 backups!)
    # and OpenAI pinned to 1000.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:1000:{h1000}",
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:1000:{h1000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    # Count provenance lookups across planning + execution.
    orig_prov = uninstall._provenance_stamps
    calls = 0

    def counting_prov(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_prov(*args, **kwargs)

    monkeypatch.setattr(uninstall, "_provenance_stamps", counting_prov)

    t0 = time.perf_counter()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    elapsed = time.perf_counter() - t0

    assert rc == 0
    assert json.loads(settings.read_bytes())["env"] == {"KEEP": "yes"}
    # Quadratic was >1,300,000 calls; inverted index stays strictly linear (~2,084 calls).
    assert calls < 5_000, f"Closure performed quadratic {calls} provenance lookups!"
    assert elapsed < 2.0, f"Closure took {elapsed:.3f}s (expected linear performance)"
