# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 24 blocker regressions (R24-B1 through R24-B4)."""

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


# ---------------------------------------------------------------------------
# 1. Codex R24-B1: Fallback MUST preserve every discovered `{}` empty-cycle
#    boundary even when handing off to pinned traversal before reaching it.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fallback_side", "fallback_kind"),
    [
        ("claude_fallback_openai_pinned", "pure"),
        ("claude_fallback_openai_pinned", "hybrid"),
        ("openai_fallback_claude_pinned", "hybrid"),
    ],
)
def test_r24_b1_fallback_handoff_preserves_discovered_empty_cycle_boundary(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fallback_side: str,
    fallback_kind: str,
) -> None:
    """Exact Codex R24-B1 reproduction across pure/hybrid fallback and both channel directions."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    if fallback_side == "claude_fallback_openai_pinned":
        fb_url, fb_inst, fb_route, fb_proxy = (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
            PROXY_2,
        )
        pin_url, pin_inst, pin_route, pin_proxy = (
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
            PROXY_1,
        )
    else:
        fb_url, fb_inst, fb_route, fb_proxy = (
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
            PROXY_1,
        )
        pin_url, pin_inst, pin_route, pin_proxy = (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
            PROXY_2,
        )

    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {pin_url: U1}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    settings.with_name("settings.json.bak.2000").write_bytes(b"{}")

    bak_3000 = settings.with_name("settings.json.bak.3000")
    b3000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_3000.write_bytes(b3000)
    h3000 = hashlib.sha256(b3000).hexdigest()

    settings.with_name("settings.json.bak.4000").write_text(
        json.dumps(
            {
                "env": {
                    fb_url: fb_proxy,
                    fb_inst: fb_proxy,
                    fb_route: f"route:3000:{h3000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    live_env = {
        fb_url: fb_proxy,
        fb_inst: fb_proxy,
        pin_url: pin_proxy,
        pin_inst: pin_proxy,
        pin_route: f"route:1000:{h1000}",
        "KEEP": "yes",
    }
    if fallback_kind == "hybrid":
        bak_5000 = settings.with_name("settings.json.bak.5000")
        b5000 = json.dumps({"env": {fb_url: fb_proxy, fb_inst: fb_proxy, "KEEP": "yes"}}).encode(
            "utf-8"
        )
        bak_5000.write_bytes(b5000)
        h5000 = hashlib.sha256(b5000).hexdigest()
        live_env[fb_route] = f"route:5000:{h5000}"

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
# 2. Codex R24-B2: Cross-channel `route:0` intervals MUST be registered during
#    initial traversal as well as closure (BOTH channel directions).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("live_channel", ["openai", "anthropic"])
def test_r24_b2_cross_channel_route_zero_expands_interval_during_initial_traversal(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_channel: str
) -> None:
    """Exact Codex R24-B2 reproduction in BOTH channel directions."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    if live_channel == "openai":
        live_url, live_inst, live_route = (
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
        )
        live_proxy = PROXY_1
        other_url, other_inst, other_route = (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
        )
        other_proxy = PROXY_2
    else:
        live_url, live_inst, live_route = (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
        )
        live_proxy = PROXY_2
        other_url, other_inst, other_route = (
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
        )
        other_proxy = PROXY_1

    # 1000: original backup (will be modified after digest is recorded in 2000!)
    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {"KEEP": "orig"}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    # 2000: other-channel `route:0` + live-channel digest for 1000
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

    # 3000: ordinary settings
    bak_3000 = settings.with_name("settings.json.bak.3000")
    b3000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_3000.write_bytes(b3000)
    h3000 = hashlib.sha256(b3000).hexdigest()

    # 4000: other-channel `route:0` + live-channel pinned to 3000
    bak_4000 = settings.with_name("settings.json.bak.4000")
    b4000 = json.dumps(
        {
            "env": {
                other_url: other_proxy,
                other_inst: other_proxy,
                other_route: "route:0",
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


def test_r24_b2_unpinned_fallback_cross_channel_route_zero_expands_interval(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unpinned fallback entry carrying cross-channel `route:0` still registers `(0, fb_ts)`."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    # 1000: backup whose digest is recorded in 2000 (tampered below).
    bak_1000 = settings.with_name("settings.json.bak.1000")
    b1000 = json.dumps({"env": {"KEEP": "orig"}}).encode("utf-8")
    bak_1000.write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    # 2000: OpenAI `route:0` + Claude digest for 1000.
    settings.with_name("settings.json.bak.2000").write_text(
        json.dumps(
            {
                "env": {
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: "route:0",
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:1000:{h1000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # 3000: ordinary settings (stops pinned handoff from 3500 before reaching 2000).
    bak_3000 = settings.with_name("settings.json.bak.3000")
    b3000 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    bak_3000.write_bytes(b3000)
    h3000 = hashlib.sha256(b3000).hexdigest()

    # 3500: pinned Claude -> 3000 (causes fallback to hand off before reading 2000).
    settings.with_name("settings.json.bak.3500").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    install._INSTALLED_MODE_KEY: f"route:3000:{h3000}",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # 4000: unpinned Claude + OpenAI `route:0`.
    settings.with_name("settings.json.bak.4000").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    "OPENAI_BASE_URL": PROXY_1,
                    install._INSTALLED_OPENAI_BASE_URL_KEY: PROXY_1,
                    install._INSTALLED_OPENAI_ROUTE_KEY: "route:0",
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    # Live: unpinned Claude only.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_2,
                    install._INSTALLED_BASE_URL_KEY: PROXY_2,
                    "KEEP": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    bak_1000.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": ATTACKER, "KEEP": "tampered"}}),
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
# 3. Codex R24-B3: Obsolete timestamp collisions strictly below authoritative
#    `{}` boundary MUST NOT block clean removal (Claude & OpenAI fallback).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("channel", ["anthropic", "openai"])
@pytest.mark.parametrize("fallback_kind", ["pure", "hybrid"])
def test_r24_b3_obsolete_timestamp_collision_below_empty_boundary_allows_clean_removal(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, channel: str, fallback_kind: str
) -> None:
    """Exact Codex R24-B3 reproduction: identical `.bak.01000` + `.bak.1000` strictly below `.bak.2000` (`{}`)."""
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

    # Colliding obsolete backups strictly below `{}` at 2000.
    b1000 = json.dumps({"env": {url_key: U1}}).encode("utf-8")
    settings.with_name("settings.json.bak.01000").write_bytes(b1000)
    settings.with_name("settings.json.bak.1000").write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    # Authoritative empty-cycle boundary at 2000.
    settings.with_name("settings.json.bak.2000").write_bytes(b"{}")

    # 3000: managed route with receipt pointing across `{}` to 1000.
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
        b4000 = json.dumps({"env": {url_key: proxy, inst_key: proxy}}).encode("utf-8")
        bak_4000.write_bytes(b4000)
        h4000 = hashlib.sha256(b4000).hexdigest()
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


@pytest.mark.parametrize("channel", ["anthropic", "openai"])
def test_r24_b3_active_collision_above_empty_boundary_still_fails_closed(
    isolated: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    """Collisions at or above the authoritative `{}` boundary MUST still fail closed."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    url_key = "ANTHROPIC_BASE_URL" if channel == "anthropic" else "OPENAI_BASE_URL"
    inst_key = (
        install._INSTALLED_BASE_URL_KEY
        if channel == "anthropic"
        else install._INSTALLED_OPENAI_BASE_URL_KEY
    )
    proxy = PROXY_2 if channel == "anthropic" else PROXY_1

    settings.with_name("settings.json.bak.2000").write_bytes(b"{}")
    b3000 = json.dumps({"env": {url_key: proxy, inst_key: proxy}}).encode("utf-8")
    settings.with_name("settings.json.bak.03000").write_bytes(b3000)
    settings.with_name("settings.json.bak.3000").write_bytes(b3000)
    settings.write_text(
        json.dumps({"env": {url_key: proxy, inst_key: proxy}}),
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
# 4. Codex R24-B4: Dynamic interval expansion MUST respect authoritative `{}`
#    boundary and NEVER reopen obsolete cycles (BOTH channel directions).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
def test_r24_b4_dynamic_interval_clamps_to_authoritative_empty_boundary(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, live_channel: str
) -> None:
    """Exact Codex R24-B4 reproduction in BOTH channel directions."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    if live_channel == "anthropic":
        live_url, live_inst, live_route = (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
        )
        live_proxy = PROXY_2
        other_url, other_inst, other_route = (
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
        )
        other_proxy = PROXY_1
    else:
        live_url, live_inst, live_route = (
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
        )
        live_proxy = PROXY_1
        other_url, other_inst, other_route = (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
        )
        other_proxy = PROXY_2

    # 1000: obsolete malformed provenance strictly below `{}` at 2000.
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps({"env": {live_url: U1, live_route: "route:notadigit"}}),
        encoding="utf-8",
    )

    # 2000: authoritative `{}` empty-cycle boundary.
    bak_2000 = settings.with_name("settings.json.bak.2000")
    b2000 = b"{}"
    bak_2000.write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    # 3000: dual-channel backup referencing 2000 AND 0.
    settings.with_name("settings.json.bak.3000").write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:2000:{h2000}",
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: "route:0",
                }
            }
        ),
        encoding="utf-8",
    )

    # Live routing pinned directly to 2000 (`{}`).
    settings.write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:2000:{h2000}",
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


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
def test_r24_b4_zero_origin_interval_defers_until_seed_empty_boundary_discovered(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, live_channel: str
) -> None:
    """When live pins a backup with live-channel `route:0` + cross-channel ref to `{}` at 2000, obsolete 1000 is never reopened."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)

    if live_channel == "anthropic":
        live_url, live_inst, live_route = (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
        )
        live_proxy = PROXY_2
        other_url, other_inst, other_route = (
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
        )
        other_proxy = PROXY_1
    else:
        live_url, live_inst, live_route = (
            "OPENAI_BASE_URL",
            install._INSTALLED_OPENAI_BASE_URL_KEY,
            install._INSTALLED_OPENAI_ROUTE_KEY,
        )
        live_proxy = PROXY_1
        other_url, other_inst, other_route = (
            "ANTHROPIC_BASE_URL",
            install._INSTALLED_BASE_URL_KEY,
            install._INSTALLED_MODE_KEY,
        )
        other_proxy = PROXY_2

    # 1000: obsolete malformed provenance strictly below `{}` at 2000.
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps({"env": {live_url: U1, live_route: "route:notadigit"}}),
        encoding="utf-8",
    )

    # 2000: authoritative `{}` empty-cycle boundary.
    bak_2000 = settings.with_name("settings.json.bak.2000")
    b2000 = b"{}"
    bak_2000.write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    # 3000: live channel `route:0`, other channel pinned to `2000` (`{}`).
    bak_3000 = settings.with_name("settings.json.bak.3000")
    b3000 = json.dumps(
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
    ).encode("utf-8")
    bak_3000.write_bytes(b3000)
    h3000 = hashlib.sha256(b3000).hexdigest()

    # Live routing pinned to 3000 (`2000` is only discovered via seed_queue!).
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

    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "no codex"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "no proxy"))
    monkeypatch.setattr(uninstall, "_check_no_proxy", lambda: ("noop", "no proxy"))

    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    final_doc = json.loads(settings.read_bytes())
    assert U1 not in settings.read_text(encoding="utf-8")
    assert live_url not in final_doc.get("env", {})
