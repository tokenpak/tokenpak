# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 25 blocker regressions (R25-B1 through R25-B4)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tokenpak.cli.commands import install, setup, uninstall

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"
U1 = "https://original-gw.invalid"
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


def _channel_keys(channel: str) -> tuple[str, str, str, str, str, str, str, str]:
    if channel == "anthropic":
        return (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
            PROXY_2,
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
            PROXY_1,
        )
    return (
        "OPENAI_BASE_URL",
        install._INSTALLED_OPENAI_BASE_URL_KEY,
        install._INSTALLED_OPENAI_ROUTE_KEY,
        PROXY_1,
        "ANTHROPIC_BASE_URL",
        install._INSTALLED_BASE_URL_KEY,
        install._INSTALLED_MODE_KEY,
        PROXY_2,
    )


# ---------------------------------------------------------------------------
# 1. Codex R25-B1: Clamping MUST preserve the active portion `(lb, upper)` of
#    crossing cross-channel intervals (seeds, fallback refs, AND dynamic children).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
@pytest.mark.parametrize("fallback_kind", ["hybrid", "pure"])
def test_r25_b1_clamping_preserves_active_portion_of_cross_channel_seed_interval(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
    fallback_kind: str,
) -> None:
    """Exact Codex R25-B1 repro in BOTH channel directions and hybrid/pure fallback."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    (
        live_url,
        live_inst,
        live_route,
        live_proxy,
        other_url,
        other_inst,
        other_route,
        other_proxy,
    ) = _channel_keys(live_channel)

    # 1000: obsolete pre-boundary settings
    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {other_url: U1}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    # 2000: authoritative `{}` empty-cycle boundary
    settings.with_name("settings.json.bak.2000").write_bytes(b"{}")

    # 2500: active-cycle backup whose digest is recorded in 3000 (tampered below!)
    bak_2500 = settings.with_name("settings.json.bak.2500")
    b2500 = json.dumps({"env": {"KEEP": "orig"}}).encode("utf-8")
    bak_2500.write_bytes(b2500)
    h2500 = hashlib.sha256(b2500).hexdigest()

    # 3000: sits inside `(2000, 5000)`, shares other-channel `->1000` AND records digest for 2500.
    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: f"route:1000:{h1000}",
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:2500:{h2500}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # 4000: ordinary settings where primary chain terminates.
    bak_4000 = settings.with_name("settings.json.bak.4000")
    b4000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_4000.write_bytes(b4000)
    h4000 = hashlib.sha256(b4000).hexdigest()

    # 4500: primary channel pinned to 4000 (fallback hands off here!).
    settings.with_name("settings.json.bak.4500").write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:4000:{h4000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # 5000: unpinned live channel + other-channel pinned across `{}` to 1000.
    bak_5000 = settings.with_name("settings.json.bak.5000")
    b5000 = json.dumps(
        {
            "env": {
                live_url: live_proxy,
                live_inst: live_proxy,
                other_url: other_proxy,
                other_inst: other_proxy,
                other_route: f"route:1000:{h1000}",
                "KEEP": "yes",
            }
        }
    ).encode("utf-8")
    bak_5000.write_bytes(b5000)
    h5000 = hashlib.sha256(b5000).hexdigest()

    if fallback_kind == "hybrid":
        live_env = {
            live_url: live_proxy,
            live_inst: live_proxy,
            live_route: f"route:5000:{h5000}",
            "KEEP": "yes",
        }
    else:
        live_env = {
            live_url: live_proxy,
            live_inst: live_proxy,
            "KEEP": "yes",
        }
    settings.write_text(json.dumps({"env": live_env}), encoding="utf-8")

    # Modify active-cycle backup 2500 after its digest was recorded in 3000!
    bak_2500.write_text(
        json.dumps({"env": {live_url: ATTACKER, "KEEP": "tampered"}}),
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


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
def test_r25_b1_clamping_preserves_active_portion_of_dynamically_discovered_child_interval(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
) -> None:
    """Dynamically discovered closure node referencing `1000 < 2000` still scans clamped `(2000, 5000)`."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    (
        live_url,
        live_inst,
        live_route,
        live_proxy,
        other_url,
        other_inst,
        other_route,
        other_proxy,
    ) = _channel_keys(live_channel)

    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {other_url: U1}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    bak_2000 = settings.with_name("settings.json.bak.2000")
    b2000 = b"{}"
    bak_2000.write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    # 2500: modified active-cycle backup referenced by 3000.
    bak_2500 = settings.with_name("settings.json.bak.2500")
    b2500 = json.dumps({"env": {"KEEP": "orig"}}).encode("utf-8")
    bak_2500.write_bytes(b2500)
    h2500 = hashlib.sha256(b2500).hexdigest()

    # 3000: shares other-channel `->1000` + records live-channel digest for 2500.
    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: f"route:1000:{h1000}",
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:2500:{h2500}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # 4000: pinned to 2000 (`{}`) on live channel so live's interval `(4000, None)` discovers 5000.
    bak_4000 = settings.with_name("settings.json.bak.4000")
    b4000 = json.dumps(
        {
            "env": {
                live_url: live_proxy,
                live_inst: live_proxy,
                live_route: f"route:2000:{h2000}",
                "KEEP": "yes",
            }
        }
    ).encode("utf-8")
    bak_4000.write_bytes(b4000)
    h4000 = hashlib.sha256(b4000).hexdigest()

    # 5000: discovered dynamically inside `(4000, None)` via live `->4000`, AND points other-channel `->1000`!
    settings.with_name("settings.json.bak.5000").write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:4000:{h4000}",
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: f"route:1000:{h1000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # Live pins 4000 -> 2000 (`{}`), so `known_empty_ts = 2000` BEFORE 5000 is expanded!
    settings.write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:4000:{h4000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    bak_2500.write_text(
        json.dumps({"env": {live_url: ATTACKER, "KEEP": "tampered"}}),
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
# 2. Codex R25-B2: Retired 5-field `route:<ts>:<digest>:0:0` receipts MUST
#    preserve explicit zero-origin provenance (BOTH channels).
# ---------------------------------------------------------------------------


def test_r25_b2_provenance_stamps_preserves_zero_origin_on_retired_five_field_receipts() -> None:
    """Direct invariant check: retired 5-field `route:3000:<digest>:0:0` includes `"0"`."""
    h = "a" * 64
    claude_doc = {"env": {install._INSTALLED_MODE_KEY: f"route:3000:{h}:0:0"}}
    openai_doc = {"env": {install._INSTALLED_OPENAI_ROUTE_KEY: f"route:3000:{h}:0:0"}}
    assert uninstall._provenance_stamps(claude_doc, openai_only=False) == frozenset({"3000", "0"})
    assert uninstall._provenance_stamps(openai_doc, openai_only=True) == frozenset({"3000", "0"})


@pytest.mark.parametrize("live_channel", ["openai", "anthropic"])
def test_r25_b2_retired_five_field_receipt_expands_zero_origin_and_catches_tampering(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
) -> None:
    """Exact Codex R25-B2 repro in BOTH channel directions."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    (
        live_url,
        live_inst,
        live_route,
        live_proxy,
        other_url,
        other_inst,
        other_route,
        other_proxy,
    ) = _channel_keys(live_channel)

    # 1000: backup whose digest is recorded in 2000 (tampered below!).
    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {"KEEP": "orig"}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    # 2000: other-channel literal `route:0` + live-channel digest for 1000.
    settings.with_name("settings.json.bak.2000").write_text(
        json.dumps(
            {
                "env": {
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: "route:0",
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:1000:{h1000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # 3000: ordinary settings.
    bak_3000 = settings.with_name("settings.json.bak.3000")
    b3000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_3000.write_bytes(b3000)
    h3000 = hashlib.sha256(b3000).hexdigest()

    # 4000: retired 5-field `route:3000:<h3000>:0:0` on other channel + live pinned to 3000.
    bak_4000 = settings.with_name("settings.json.bak.4000")
    b4000 = json.dumps(
        {
            "env": {
                other_url: other_proxy,
                other_inst: other_proxy,
                other_route: f"route:3000:{h3000}:0:0",
                live_url: live_proxy,
                live_inst: live_proxy,
                live_route: f"route:3000:{h3000}",
                "KEEP": "yes",
            }
        }
    ).encode("utf-8")
    bak_4000.write_bytes(b4000)
    h4000 = hashlib.sha256(b4000).hexdigest()

    # Live retains ONLY live_channel pinned to 4000.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:4000:{h4000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # Modify backup 1000 after its digest was recorded in 2000.
    bak_1000.write_text(
        json.dumps({"env": {live_url: ATTACKER, "KEEP": "tampered"}}),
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
# 3. Codex R25-B3: Deferred zero intervals (direct AND cross-channel) MUST
#    resolve reachable `{}` boundaries BEFORE enforcing errors on obsolete backups.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
@pytest.mark.parametrize("obsolete_kind", ["malformed", "collision"])
@pytest.mark.parametrize("interval_source", ["live_route_zero", "cross_channel_route_zero"])
def test_r25_b3_zero_interval_resolves_reachable_empty_boundary_before_enforcing_obsolete_errors(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
    obsolete_kind: str,
    interval_source: str,
) -> None:
    """Exact Codex R25-B3 repro across both channels, malformed/collision, direct/cross-channel zero intervals."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    (
        live_url,
        live_inst,
        live_route,
        live_proxy,
        other_url,
        other_inst,
        other_route,
        other_proxy,
    ) = _channel_keys(live_channel)

    # 1000: obsolete malformed provenance OR `.bak.01000`/`.bak.1000` collision strictly below 2000.
    if obsolete_kind == "malformed":
        settings.with_name("settings.json.bak.1000").write_text(
            json.dumps({"env": {live_url: U1, live_route: "route:notadigit"}}),
            encoding="utf-8",
        )
    else:
        b1000 = json.dumps({"env": {live_url: U1}}).encode("utf-8")
        settings.with_name("settings.json.bak.01000").write_bytes(b1000)
        settings.with_name("settings.json.bak.1000").write_bytes(b1000)

    # 2000: authoritative `{}` empty-cycle boundary.
    bak_2000 = settings.with_name("settings.json.bak.2000")
    b2000 = b"{}"
    bak_2000.write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    if interval_source == "live_route_zero":
        # 3000 shares live `route:0` AND references `{}` at 2000 through the other channel.
        settings.with_name("settings.json.bak.3000").write_text(
            json.dumps(
                {
                    "env": {
                        live_url: live_proxy,
                        live_inst: live_proxy,
                        live_route: "route:0",
                        other_url: other_proxy,
                        other_inst: other_proxy,
                        other_route: f"route:2000:{h2000}",
                    }
                }
            ),
            encoding="utf-8",
        )
        # Live has `route:0`.
        settings.write_text(
            json.dumps(
                {
                    "env": {
                        live_url: live_proxy,
                        live_inst: live_proxy,
                        live_route: "route:0",
                    }
                }
            ),
            encoding="utf-8",
        )
    else:
        # 3000 shares other-channel `route:0` AND references `{}` at 2000 on live channel.
        settings.with_name("settings.json.bak.3000").write_text(
            json.dumps(
                {
                    "env": {
                        other_url: other_proxy,
                        other_inst: other_proxy,
                        other_route: "route:0",
                        live_url: live_proxy,
                        live_inst: live_proxy,
                        live_route: f"route:2000:{h2000}",
                    }
                }
            ),
            encoding="utf-8",
        )
        # 4000: ordinary settings.
        bak_4000 = settings.with_name("settings.json.bak.4000")
        b4000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
        bak_4000.write_bytes(b4000)
        h4000 = hashlib.sha256(b4000).hexdigest()
        # 5000: live pinned to 4000 + other-channel `route:0` (registers cross-channel `(0, 5000)`!).
        bak_5000 = settings.with_name("settings.json.bak.5000")
        b5000 = json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:4000:{h4000}",
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: "route:0",
                    "KEEP": "yes",
                }
            }
        ).encode("utf-8")
        bak_5000.write_bytes(b5000)
        h5000 = hashlib.sha256(b5000).hexdigest()
        settings.write_text(
            json.dumps(
                {
                    "env": {
                        live_url: live_proxy,
                        live_inst: live_proxy,
                        live_route: f"route:5000:{h5000}",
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
    assert U1 not in settings.read_text(encoding="utf-8")
    assert live_url not in final_doc.get("env", {})


@pytest.mark.parametrize("failure_point", ["collision_at_boundary", "malformed_above_boundary"])
def test_r25_b3_errors_at_or_above_final_empty_boundary_still_fail_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
) -> None:
    """Errors AT `ts == final_empty_ts` or ABOVE `ts > final_empty_ts` MUST still fail closed."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    bak_2000 = settings.with_name("settings.json.bak.2000")
    b2000 = b"{}"
    bak_2000.write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    if failure_point == "collision_at_boundary":
        settings.with_name("settings.json.bak.02000").write_bytes(b2000)
    else:
        settings.with_name("settings.json.bak.2500").write_text(
            json.dumps({"env": {install._INSTALLED_MODE_KEY: "route:notadigit"}}),
            encoding="utf-8",
        )

    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: "route:0",
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:2000:{h2000}",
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
                    install._INSTALLED_MODE_KEY: "route:0",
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


def test_r25_b3_multihop_boundary_discovery_discards_obsolete_malformed_backup(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two-hop discovery (`3000 -> 2500 -> 2000({})`) still discards obsolete malformed `1000`."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps({"env": {install._INSTALLED_MODE_KEY: "route:notadigit"}}),
        encoding="utf-8",
    )
    b2000 = b"{}"
    settings.with_name("settings.json.bak.2000").write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    b2500 = json.dumps(
        {
            "env": {
                "OPENAI_BASE_URL": PROXY_1,
                install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                install._INSTALLED_OPENAI_ROUTE_KEY: f"route:2000:{h2000}",
            }
        }
    ).encode("utf-8")
    settings.with_name("settings.json.bak.2500").write_bytes(b2500)
    h2500 = hashlib.sha256(b2500).hexdigest()

    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: "route:0",
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: f"route:2500:{h2500}",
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
                    install._INSTALLED_MODE_KEY: "route:0",
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert "ANTHROPIC_BASE_URL" not in json.loads(settings.read_bytes()).get("env", {})


# ---------------------------------------------------------------------------
# 4. Codex R25-B4: Auxiliary receipt obligations collected BEFORE `{}` boundary
#    discovery MUST reconcile against `final_empty_ts` (still enforcing `ts >= final_empty_ts`).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
@pytest.mark.parametrize("discovery_path", ["pinned_chain", "closure_child"])
def test_r25_b4_obsolete_auxiliary_receipt_reconciles_against_later_empty_boundary(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
    discovery_path: str,
) -> None:
    """Exact Codex R25-B4 repro: unavailable auxiliary backup 1000 below `{}` at 2000 succeeds."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    (
        live_url,
        live_inst,
        live_route,
        live_proxy,
        other_url,
        other_inst,
        other_route,
        other_proxy,
    ) = _channel_keys(live_channel)

    # Note: backup 1000 does NOT exist (unavailable)!
    fake_h1000 = "c" * 64

    # 2000: authoritative `{}` empty-cycle boundary.
    bak_2000 = settings.with_name("settings.json.bak.2000")
    b2000 = b"{}"
    bak_2000.write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    if discovery_path == "pinned_chain":
        # 3000: primary channel -> 2000 (`{}`), auxiliary channel -> unavailable 1000.
        bak_3000 = settings.with_name("settings.json.bak.3000")
        b3000 = json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:2000:{h2000}",
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: f"route:1000:{fake_h1000}",
                }
            }
        ).encode("utf-8")
        bak_3000.write_bytes(b3000)
        h3000 = hashlib.sha256(b3000).hexdigest()

        settings.write_text(
            json.dumps(
                {
                    "env": {
                        live_url: live_proxy,
                        live_inst: live_proxy,
                        live_route: f"route:3000:{h3000}",
                    }
                }
            ),
            encoding="utf-8",
        )
    else:
        # 3000: discovered in closure via `route:0`, records `{}` at 2000 + unavailable auxiliary 1000.
        settings.with_name("settings.json.bak.3000").write_text(
            json.dumps(
                {
                    "env": {
                        live_url: live_proxy,
                        live_inst: live_proxy,
                        live_route: "route:0",
                        other_url: other_proxy,
                        other_inst: other_proxy,
                        other_route: f"route:2000:{h2000}:1000:{fake_h1000}",
                    }
                }
            ),
            encoding="utf-8",
        )
        settings.write_text(
            json.dumps(
                {
                    "env": {
                        live_url: live_proxy,
                        live_inst: live_proxy,
                        live_route: "route:0",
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
    assert live_url not in final_doc.get("env", {})


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
def test_r25_b4_wrong_digest_at_empty_boundary_itself_still_fails_closed(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
) -> None:
    """Reconciliation MUST strictly preserve digest verification AT `ts == final_empty_ts`."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    (
        live_url,
        live_inst,
        live_route,
        live_proxy,
        other_url,
        other_inst,
        other_route,
        other_proxy,
    ) = _channel_keys(live_channel)

    settings.with_name("settings.json.bak.2000").write_bytes(b"{}")
    wrong_h2000 = "d" * 64

    # 3000 discovered via `route:0`, records WRONG digest for `{}` at 2000 itself!
    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:0",
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: f"route:2000:{wrong_h2000}",
                }
            }
        ),
        encoding="utf-8",
    )
    settings.write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:0",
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


def test_r25_b4_stamp_only_openai_below_boundary_reconciles_while_at_boundary_fails(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stamp-only auxiliary OpenAI `route:1000` below `{}` at 2000 succeeds; `route:2000` without digest fails."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    b2000 = b"{}"
    settings.with_name("settings.json.bak.2000").write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    # Case A: Stamp-only auxiliary OpenAI `route:1000` strictly below `{}` at 2000 -> rc=0.
    b3000 = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": PROXY_2,
                install._INSTALLED_BASE_URL_KEY: PROXY_2,
                install._INSTALLED_MODE_KEY: f"route:2000:{h2000}",
                "OPENAI_BASE_URL": PROXY_1,
                install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                install._INSTALLED_OPENAI_ROUTE_KEY: "route:1000",
            }
        }
    ).encode("utf-8")
    settings.with_name("settings.json.bak.3000").write_bytes(b3000)
    h3000 = hashlib.sha256(b3000).hexdigest()
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:3000:{h3000}",
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0

    # Case B: Stamp-only OpenAI `route:2000` AT `{}` boundary itself with no digest for 2000 -> rc=1.
    b3000_b = json.dumps(
        {
            "env": {
                "ANTHROPIC_BASE_URL": PROXY_2,
                install._INSTALLED_BASE_URL_KEY: PROXY_2,
                install._INSTALLED_MODE_KEY: "route:2000",
                "OPENAI_BASE_URL": PROXY_1,
                install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                install._INSTALLED_OPENAI_ROUTE_KEY: "route:2000",
            }
        }
    ).encode("utf-8")
    settings.with_name("settings.json.bak.3000").write_bytes(b3000_b)
    h3000_b = hashlib.sha256(b3000_b).hexdigest()
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:3000:{h3000_b}",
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
