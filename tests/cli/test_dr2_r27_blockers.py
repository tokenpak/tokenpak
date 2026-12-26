# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 27 blocker regressions (R27-B1)."""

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
# Codex R27-B1: Non-monotonic / self-invalid candidates MUST NOT activate
# their timestamp or expand references before their own validity is verified.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
@pytest.mark.parametrize(
    "probe_mode",
    [
        "ordinary_1000_control",
        "invalid_forward_ref",
        "boundary_ref_removed",
        "independently_reachable_boundary",
    ],
)
def test_r27_b1_invalid_forward_reference_cannot_suppress_own_error_or_collision(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
    probe_mode: str,
) -> None:
    """Exact Codex R27-B1 matrix across BOTH channel directions and all four probe controls."""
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

    # .1000: ordinary control OR invalid forward reference `route:3000`.
    if probe_mode == "ordinary_1000_control":
        settings.with_name("settings.json.bak.1000").write_text(
            json.dumps({"env": {"KEEP": "yes"}}),
            encoding="utf-8",
        )
    else:
        settings.with_name("settings.json.bak.1000").write_text(
            json.dumps(
                {
                    "env": {
                        live_url: live_proxy,
                        live_inst: live_proxy,
                        live_route: "route:3000",
                        "KEEP": "yes",
                    }
                }
            ),
            encoding="utf-8",
        )

    # .1500 and .01500: numeric timestamp collision.
    b1500 = json.dumps({"env": {"KEEP": "yes"}}).encode("utf-8")
    settings.with_name("settings.json.bak.01500").write_bytes(b1500)
    settings.with_name("settings.json.bak.1500").write_bytes(b1500)

    # .2000: `{}` empty-cycle boundary.
    b2000 = b"{}"
    settings.with_name("settings.json.bak.2000").write_bytes(b2000)
    h2000 = hashlib.sha256(b2000).hexdigest()

    # .3000: shares live `route:0`.
    settings.with_name("settings.json.bak.3000").write_text(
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

    # .4000: links to `1000` (or `0` in independent control) + other-channel `2000` (`{}`).
    env_4000 = {
        live_url: live_proxy,
        live_inst: live_proxy,
        live_route: "route:0" if probe_mode == "independently_reachable_boundary" else "route:1000",
        "KEEP": "yes",
    }
    if probe_mode != "boundary_ref_removed":
        env_4000[other_url] = other_proxy
        env_4000[other_inst] = other_proxy
        env_4000[other_route] = f"route:2000:{h2000}"
    settings.with_name("settings.json.bak.4000").write_text(
        json.dumps({"env": env_4000}),
        encoding="utf-8",
    )

    # Live: `route:0`.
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
        assert codex_calls == ["codex"]
    else:
        assert rc == 1
        assert settings.read_bytes() == before
        assert codex_calls == []
        assert stop_calls == []
        assert check_calls == []
        assert pkg_calls == []
        assert cfg.is_file()


@pytest.mark.parametrize("live_channel", ["anthropic", "openai"])
@pytest.mark.parametrize("self_invalid_kind", ["self_reference", "missing_owned_conflict"])
def test_r27_b1_self_reference_or_direct_spec_conflict_cannot_suppress_own_error(
    isolated: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_channel: str,
    self_invalid_kind: str,
) -> None:
    """Self-referencing (`ref_ts == ts`) or `missing_owned`-conflicting `.1000` MUST NOT activate `.4000 -> .2000`."""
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

    if self_invalid_kind == "self_reference":
        # .1000 matches live `route:0` AND has invalid self-reference `route:1000` on other channel.
        env_1000 = {
            live_url: live_proxy,
            live_inst: live_proxy,
            live_route: "route:0",
            other_url: other_proxy,
            other_inst: other_proxy,
            other_route: "route:1000",
            "KEEP": "yes",
        }
    else:
        # .1000 matches live `route:0` AND has an unrouted attacker gateway (`missing_owned` conflict!).
        env_1000 = {
            live_url: ATTACKER,
            live_route: "route:0",
            "KEEP": "yes",
        }
    settings.with_name("settings.json.bak.1000").write_text(
        json.dumps({"env": env_1000}),
        encoding="utf-8",
    )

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
                    live_route: "route:1000",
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
