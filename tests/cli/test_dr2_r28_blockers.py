# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 28 blocker regressions (R28-B1)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tokenpak.cli.commands import install, setup, uninstall

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"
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
# Codex R28-B1: Cross-channel Rule B ownership conflict MUST fail prevalidation
# BEFORE activating `ref_ts` or expanding references (BOTH channel directions).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
@pytest.mark.parametrize(
    "probe_mode",
    [
        "cross_channel_conflict_with_collision",
        "remove_discovery_link",
        "direct_ownership_conflict",
        "independently_reachable_boundary",
        "remove_boundary_and_collision",
    ],
)
def test_r28_b1_cross_channel_rule_b_ownership_conflict_cannot_suppress_own_error_or_collision(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
    probe_mode: str,
) -> None:
    """Exact Codex R28-B1 probe matrix with valid backup digests in BOTH channel directions."""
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

    # .500: ordinary baseline.
    b500 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    settings.with_name("settings.json.bak.500").write_bytes(b500)
    h500 = hashlib.sha256(b500).hexdigest()

    # .1000: conflicting managed URL on tracked channel + cross-channel `route:0` discovery link.
    env_1000: dict[str, str] = {
        live_url: ATTACKER,
        live_inst: live_proxy,
        live_route: "route:0" if probe_mode == "direct_ownership_conflict" else f"route:500:{h500}",
        "KEEP": "yes",
    }
    if probe_mode != "remove_discovery_link":
        env_1000[other_url] = other_proxy
        env_1000[other_inst] = other_proxy
        env_1000[other_route] = "route:0"
    b1000 = json.dumps({"env": env_1000}).encode("utf-8")
    settings.with_name("settings.json.bak.1000").write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    if probe_mode != "remove_boundary_and_collision":
        # .1500 and .01500: numeric timestamp collision.
        b1500 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
        settings.with_name("settings.json.bak.01500").write_bytes(b1500)
        settings.with_name("settings.json.bak.1500").write_bytes(b1500)

        # .2000: authoritative `{}` empty-cycle boundary.
        b2000 = b"{}"
        settings.with_name("settings.json.bak.2000").write_bytes(b2000)
        h2000 = hashlib.sha256(b2000).hexdigest()

        # .4000: tracked channel references .1000 (or `route:0` in independent control),
        # other channel references .2000 (`{}`).
        settings.with_name("settings.json.bak.4000").write_text(
            json.dumps(
                {
                    "env": {
                        live_url: live_proxy,
                        live_inst: live_proxy,
                        live_route: (
                            "route:0"
                            if probe_mode == "independently_reachable_boundary"
                            else f"route:1000:{h1000}"
                        ),
                        other_url: other_proxy,
                        other_inst: other_proxy,
                        other_route: f"route:2000:{h2000}",
                        "KEEP": "yes",
                    }
                }
            ),
            encoding="utf-8",
        )

    # Live: owned tracked-channel `route:0`.
    settings.write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:0",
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
    rc = uninstall.run_uninstall(hard=True, yes=True, output_json=True)

    if probe_mode == "independently_reachable_boundary":
        assert rc == 0
        assert live_url not in json.loads(settings.read_bytes()).get("env", {})
        assert ATTACKER not in settings.read_text(encoding="utf-8")
        assert codex_calls == ["codex"]
    else:
        assert rc == 1
        assert settings.read_bytes() == before
        assert ATTACKER not in settings.read_text(encoding="utf-8")
        assert codex_calls == []
        assert stop_calls == []
        assert check_calls == []
        assert pkg_calls == []
        assert cfg.is_file()


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
@pytest.mark.parametrize("management_marker", ["installed_url_key_only", "route_stamp_only"])
def test_r28_b1_cross_channel_rule_b_partial_management_markers_fail_prevalidation(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
    management_marker: str,
) -> None:
    """Rule B MUST also fire when `.1000` carries ONLY `TOKENPAK_INSTALLED_*BASE_URL` or ONLY a route stamp."""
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

    b500 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    settings.with_name("settings.json.bak.500").write_bytes(b500)
    h500 = hashlib.sha256(b500).hexdigest()

    env_1000: dict[str, str] = {
        live_url: ATTACKER,
        other_url: other_proxy,
        other_inst: other_proxy,
        other_route: "route:0",
        "KEEP": "yes",
    }
    if management_marker == "installed_url_key_only":
        env_1000[live_inst] = live_proxy
    else:
        env_1000[live_route] = f"route:500:{h500}"
    b1000 = json.dumps({"env": env_1000}).encode("utf-8")
    settings.with_name("settings.json.bak.1000").write_bytes(b1000)
    h1000 = hashlib.sha256(b1000).hexdigest()

    b1500 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    settings.with_name("settings.json.bak.01500").write_bytes(b1500)
    settings.with_name("settings.json.bak.1500").write_bytes(b1500)

    b2000 = b"{}"
    settings.with_name("settings.json.bak.2000").write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    settings.with_name("settings.json.bak.4000").write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: f"route:1000:{h1000}",
                    other_url: other_proxy,
                    other_inst: other_proxy,
                    other_route: f"route:2000:{h2000}",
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
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:0",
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
    assert ATTACKER not in settings.read_text(encoding="utf-8")
    assert codex_calls == []
    assert stop_calls == []
    assert check_calls == []
    assert pkg_calls == []
    assert cfg.is_file()


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
def test_r28_b1_inactive_untracked_channel_contradiction_does_not_false_positive(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
) -> None:
    """Positive control: Rule B prevalidation applies ONLY to live-tracked channels (`url_key in live_routed`)."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    (
        live_url,
        live_inst,
        live_route,
        live_proxy,
        other_url,
        other_inst,
        _other_route,
        other_proxy,
    ) = _channel_keys(live_channel)

    # .1000 has clean owned `live_channel` (`route:0`), while inactive `other_channel`
    # (NOT routed in live!) had an unowned URL alongside its old installed marker.
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps(
            {
                "env": {
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:0",
                    other_url: ATTACKER,
                    other_inst: other_proxy,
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
                    live_url: live_proxy,
                    live_inst: live_proxy,
                    live_route: "route:0",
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
    assert live_url not in json.loads(settings.read_bytes()).get("env", {})
